'use strict';

async function commandRequest(path, method = 'GET', body, signal) {
  const response = await fetch(path, {method, cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000),
    ...(body === undefined ? {} : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
  const data = await response.json();
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail : null;
    throw new Error(detail || 'Request was not confirmed.');
  }
  return data;
}

function commandRun() {
  return {
    tracks: [], definitions: [], command: '', loading: false, busy: false, status: '',
    async show(tracks) {
      if (this.busy) return;
      this.tracks = tracks.map(track => ({recording_id: track.recording_id ?? track.track_id ?? null,
        video_id: track.video_id ?? null, local_id: track.local_id ?? null}));
      this.command = '';
      this.definitions = [];
      this.status = '';
      this.loading = true;
      this.$root.showModal();
      try {
        this.definitions = (await commandRequest('/commands/definitions')).items.filter(item => item.enabled);
      } catch (error) { console.debug('Command definitions unavailable', error); }
      finally { this.loading = false; }
    },
    close() { if (!this.busy) this.tracks = []; },
    async run() {
      if (this.busy || !this.command || !this.tracks.length) return;
      this.busy = true;
      try {
        await commandRequest('/commands/run', 'POST', {command_id: this.command, tracks: this.tracks});
        this.command = '';
        this.$root.close();
        this.tracks = [];
        window.dispatchEvent(new CustomEvent('command-run-queued'));
      } catch (error) {
        console.debug('Command submission unconfirmed', error);
        this.status = 'Submission was not confirmed. Check execution history before trying again.';
        this.command = '';
      } finally { this.busy = false; }
    },
  };
}
