(() => {
  if (window.playbackSources) return;

  const LOCAL_AUDIO_PREFIX = '/local-audio/';
  const UNPLAYABLE_REASONS = new Set([
    'media_decode', 'media_unsupported', 'youtube_unplayable',
    'Radio occurrence has no playable source',
  ]);

  class UnplayableOccurrence extends Error {}

  function matchesYouTubePlayback(sample, videoId, playbackId, requireToken = false) {
    if (!sample?.video_id) return false;
    // YouTube can substitute a video within the document opened for this
    // occurrence. The app-issued playback token identifies that request; the
    // requested video ID alone cannot identify its actual output or ending.
    // Legacy observations without a token still require the exact video.
    // This transport identity never establishes a catalog recording association.
    if (playbackId && sample.playback_id) return sample.playback_id === playbackId;
    return !requireToken && sample.video_id === videoId;
  }

  function newCaptureId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  }

  function addAudibleRange(ranges, start, end) {
    const combined = [...ranges, [start, end]].sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const [from, to] of combined) {
      const last = merged.at(-1);
      if (last && from <= last[1]) last[1] = Math.max(last[1], to);
      else merged.push([from, to]);
    }
    return merged.slice(0, 64);
  }

  async function submitListen(mediaUrl, data) {
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const response = await fetch('/playback/local-listen/' + mediaUrl.slice(LOCAL_AUDIO_PREFIX.length), {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data),
          signal: AbortSignal.timeout(3500), keepalive: true,
        });
        if (response.ok) return 'accepted';
        if (response.status >= 400 && response.status < 500 && response.status !== 429) return 'rejected';
      } catch (error) {
        console.debug('Could not confirm local listening evidence', error);
      }
      if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 400 * (attempt + 1)));
    }
    return 'retry';
  }

  function measureLocalLevels(audio, playId) {
    const url = audio.getAttribute('src');
    if (!url?.startsWith(LOCAL_AUDIO_PREFIX) || !audio.captureStream ||
        typeof MediaStreamTrackProcessor !== 'function' || !(audio.duration > 0) || !Number.isFinite(audio.duration)) return;
    const localId = decodeURIComponent(url.slice(LOCAL_AUDIO_PREFIX.length));
    const bucketCount = Math.ceil(audio.duration * 2);
    let nextPosition = audio.currentTime;
    let missing = nextPosition === 0 ? Infinity : 0;
    let stream, track, reader, samples, bucket = -1, power = 0, count = 0, peak = 0;
    function flush() {
      if (!count) return;
      const levels = [[bucket, Math.min(1, power / count), Math.min(1, peak)]];
      power = count = peak = 0;
      window.playbackStatus.sendLocalLevels(localId, playId, bucketCount, levels);
    }
    function stop() {
      reader?.cancel().catch(() => {});
      reader = null;
      stream?.getTracks().forEach(track => track.stop());
      flush();
    }
    // Analyse a copy. The HTML audio element remains the sole audible output.
    try {
      stream = audio.captureStream();
      track = stream.getAudioTracks()[0];
      reader = new MediaStreamTrackProcessor({track, maxBufferSize: 32}).readable.getReader();
    } catch (error) {
      stop();
      return;
    }
    async function readLevels() {
      try {
        while (reader) {
          const {value: frame} = await reader.read();
          if (!frame) break;
          try {
            const position = audio.currentTime;
            if (!reader || audio.paused || audio.seeking || audio.muted || !audio.volume ||
                audio.readyState < 2 || !(position >= 0 && position < audio.duration)) continue;
            // Captured PCM can lead the output clock. Count samples between
            // discontinuities and split each channel at the same song boundary.
            const rate = frame.sampleRate / audio.playbackRate;
            // Capture may miss whole blocks before the tap opens. A late
            // callback overstates that gap, so keep the smallest estimate
            // until the initial output buffer has played.
            if (missing > 0 && nextPosition < .5) {
              const stats = track.stats;
              if (!stats || stats.minimumLatency * frame.sampleRate / 1000 < frame.numberOfFrames) missing = 0;
              else {
                const buffered = stats.latency * frame.sampleRate / 1000;
                const captured = stats.deliveredFrames - frame.numberOfFrames;
                missing = Math.min(missing, Math.round((position * rate + buffered - captured) / frame.numberOfFrames));
                if (missing > 0 && position * rate >= buffered) {
                  nextPosition += missing * frame.numberOfFrames / rate;
                  missing = 0;
                }
              }
            }
            if (Math.abs(position - nextPosition) >= .5) nextPosition = position;
            const start = Math.round(nextPosition * rate);
            nextPosition = (start + frame.numberOfFrames) / rate;
            if (samples?.length !== frame.numberOfFrames) samples = new Float32Array(frame.numberOfFrames);
            for (let offset = 0; offset < frame.numberOfFrames;) {
              const index = Math.floor(2 * (start + offset) / rate);
              if (index >= bucketCount) break;
              if (index !== bucket) flush();
              bucket = index;
              const end = Math.min(frame.numberOfFrames, Math.ceil((index + 1) * rate / 2) - start);
              const length = end - offset;
              for (let planeIndex = 0; planeIndex < frame.numberOfChannels; planeIndex++) {
                frame.copyTo(samples, {planeIndex, format: 'f32-planar', frameOffset: offset, frameCount: length});
                for (let i = 0; i < length; i++) {
                  const x = samples[i];
                  power += x * x;
                  peak = Math.max(peak, Math.abs(x));
                }
                count += length;
              }
              offset = end;
            }
          } finally { frame.close(); }
        }
      } catch (error) { console.debug('Playback measurement interrupted', error); }
      finally { stop(); }
    }
    readLevels();
    return stop;
  }

  function localSource(progress) {
    let audio, stopLevels, playId;
    function finishLevels() {
      stopLevels?.();
      stopLevels = null;
    }
    // Chromium can deliver the first audio frames before the playing event.
    // Either the play request or the metadata can arrive first.
    function startLevels() {
      if (!audio.paused && audio.readyState >= 1) stopLevels ||= measureLocalLevels(audio, playId);
    }
    window.addEventListener('pagehide', finishLevels);
    let lastAudible = null;
    function reportProgress() {
      if (audio?.getAttribute('src') && Number.isFinite(audio.duration)) {
        const position = audio.currentTime;
        const now = performance.now();
        const audible = (!audio.paused || audio.ended) && !audio.seeking && !audio.muted && audio.volume > 0;
        const previous = lastAudible;
        lastAudible = audible ? {now, position} : null;
        const distance = previous ? position - previous.position : 0;
        const range = previous && audible && distance > 0 &&
          distance <= (now - previous.now) / 1000 * audio.playbackRate + 0.3 ? [previous.position, position] : null;
        progress({position, duration: audio.duration, range, ended: audio.ended});
      }
    }
    function bindAudio(element) {
      // Queued pause and emptied events from a retired file must not close
      // the next file's capture or change its listening ranges.
      function listen(events, handle) {
        for (const event of events) element.addEventListener(event, () => {
          if (audio === element) handle();
        });
      }
      listen(['play', 'loadedmetadata', 'playing'], startLevels);
      listen(['pause', 'ended', 'emptied', 'error', 'seeking'], finishLevels);
      listen(['playing', 'timeupdate', 'ended'], reportProgress);
      listen(['pause', 'seeking', 'volumechange', 'waiting', 'ratechange'], () => { lastAudible = null; });
    }
    let ended = null;
    let failed = null;
    async function play(signal) {
      let timer;
      let abort;
      try {
        await Promise.race([audio.play(), new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('Local audio startup timed out')), 10000);
          abort = () => reject(signal.reason);
          signal?.addEventListener('abort', abort, {once: true});
        })]);
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener('abort', abort);
      }
    }
    return {
      reportProgress,
      async start(entry, onEnded, signal, onFailure, position) {
        // Chromium can attach a new file to the previous captureStream even
        // after its tracks were stopped. Give each file its own element so
        // capture starts at the first frame. Pause and seek keep that element.
        audio?.remove();
        audio = document.body.appendChild(document.createElement('audio'));
        bindAudio(audio);
        playId = String(Date.now());
        lastAudible = null;
        ended = onEnded;
        failed = () => onFailure(audio.error || new Error('Local audio failed'));
        audio.addEventListener('ended', ended, {once: true});
        audio.addEventListener('error', failed, {once: true});
        audio.src = entry.mediaUrl;
        if (position > 0) audio.currentTime = position;
        lastAudible = {now: performance.now(), position: position > 0 ? position : 0};
        await play(signal);
      },
      async setPaused(paused) {
        if (paused) audio.pause();
        else await play();
      },
      seek(seconds) {
        if (Number.isFinite(audio.duration) && Number.isFinite(seconds)) {
          lastAudible = null;
          audio.currentTime = Math.max(0, Math.min(seconds, audio.duration));
          return audio.currentTime;
        }
      },
      async stop() {
        finishLevels();
        lastAudible = null;
        if (ended) audio.removeEventListener('ended', ended);
        if (failed) audio.removeEventListener('error', failed);
        ended = null;
        failed = null;
        audio.pause();
        audio.removeAttribute('src');
        audio.load();
      },
    };
  }

  function youtubeSource(clientAsset = 'embedded-controller') {
    let entry = null;
    async function command(path, options = {}) {
      const response = await fetch(path, {method: 'POST', ...options,
        signal: AbortSignal.any([AbortSignal.timeout(10000), options.signal].filter(Boolean))});
      if (!response.ok) throw new Error('YouTube Music did not respond.');
      const result = await response.json();
      if (!result.ok) {
        const error = new Error(result.error || 'YouTube Music command was not admitted.');
        error.rejected = result.control_rejected === true;
        error.pending = result.pending === true;
        throw error;
      }
      return result;
    }
    async function seek(position) {
      const params = new URLSearchParams({videoId: entry.videoId, position});
      return (await command('/now-playing/seek?' + params)).position;
    }
    return {
      adopt(next) { entry = next; },
      async pauseIfPlaying() {
        // A missing or paused heartbeat cannot establish that every YouTube
        // tab is silent. The extension checks and confirms the pause itself.
        if ((await window.playbackStatus?.currentAudio?.())?.connected !== false) await command('/home/tv/takeover');
      },
      async start(next, onEnded, signal, onFailure, position, continuation, onIdentified) {
        entry = next;
        // A launch whose provider playlist already exists opens that playlist
        // (never a one-song Mix); the rest is delivered one-way afterward.
        const url = 'https://music.youtube.com/watch?v=' + encodeURIComponent(entry.videoId) +
          (entry.nativePlaylist ? '&list=' + encodeURIComponent(entry.nativePlaylist) +
            '&index=' + (Number.isSafeInteger(entry.nativeIndex) ? entry.nativeIndex : 0) : '') +
          (position > 0 ? '&t=' + Math.floor(position) : '');
        const dispatch = command('/play', {
          signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
          headers: {'Content-Type': 'application/json', 'X-Playback-Client': clientAsset},
          body: JSON.stringify({url, continuation, generated: entry.generated === true, mixed: true,
            playlistId: entry.playlistId ?? null, occurrenceId: entry.occurrenceId ?? null,
            albumId: entry.albumId ?? null,
            radioLaunchId: entry.radioLaunchId, playbackId: entry.playbackIntentId}),
        });
        let playbackId = entry.playbackIntentId;
        if (playbackId) {
          // The app supplied this request identity before dispatch. A held or
          // lost HTTP receipt cannot delay the writer queue or worker startup,
          // and cannot authorize replaying or pausing uncertain current audio.
          void dispatch.catch(error => {
            if (!signal.aborted) console.debug('Playback dispatch receipt unavailable', error);
          });
        } else ({playback_id: playbackId} = await dispatch);
        if (!playbackId) throw new Error('Playback dispatch response has no request token.');
        signal.throwIfAborted();
        onIdentified?.(playbackId);
        return {playbackId, pending: true};
      },
      seek,
      async setPaused(paused) {
        const params = new URLSearchParams({
          action: paused ? 'pause' : 'play', videoId: entry.videoId,
        });
        await command('/now-playing/toggle?' + params);
      },
      async stop({pause = true, handoff = false} = {}) {
        if (entry && pause) {
          // Source crossings require silence before starting local output.
          // An ordinary stop only dispatches Pause, with no extension reply.
          try {
            if (handoff) await command('/home/tv/takeover');
            else await command('/now-playing/toggle?' + new URLSearchParams({action: 'pause', videoId: entry.videoId}));
          } catch (error) {
            // If the extension bridge is explicitly disconnected, no YouTube
            // player is reachable to pause; release cleanly instead of trapping.
            if (window.playbackStatus?.audioSnapshot?.connected !== false) throw error;
          }
        }
        if (pause) entry = null;
      },
    };
  }

  function createOwnershipLock({isIdle}) {
    let releaseOwner = null;
    let ownerRequest = null;
    let pendingOperations = 0;

    function releaseIfIdle() {
      if (pendingOperations || !isIdle() || window.tvPlaybackControls?.active()) return;
      const release = releaseOwner;
      releaseOwner = null;
      release?.();
    }

    function acquire() {
      const locks = window.navigator?.locks;
      if (releaseOwner) return true;
      // Web Locks enforces one audible owner across documents. Without it,
      // starting independently in each tab would permit duplicate playback.
      if (!locks) return false;
      ownerRequest ??= new Promise((resolve, reject) => {
        const held = Promise.resolve(locks.request('tuneconsole-playback', {ifAvailable: true}, lock => {
          if (!lock) return resolve(false);
          return new Promise(release => {
            releaseOwner = release;
            resolve(true);
          });
        }));
        held.catch(reject);
      }).finally(() => { ownerRequest = null; });
      return ownerRequest;
    }

    async function whileOwned(operation, onBusy) {
      pendingOperations++;
      try {
        const owned = await acquire();
        return await (owned ? operation() : onBusy?.(window.navigator?.locks
          ? 'Playback is open in another TuneConsole tab.'
          : 'Use Chrome on localhost to play this track.'));
      } finally {
        pendingOperations--;
        releaseIfIdle();
      }
    }

    return {
      whileOwned,
      releaseIfIdle,
    };
  }

  window.playbackSources = {
    LOCAL_AUDIO_PREFIX,
    UNPLAYABLE_REASONS,
    UnplayableOccurrence,
    matchesYouTubePlayback,
    newCaptureId,
    addAudibleRange,
    submitListen,
    localSource,
    youtubeSource,
    createOwnershipLock,
  };
})();
